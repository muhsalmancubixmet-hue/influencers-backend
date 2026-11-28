"""
Backend Contact Guard & Anti-Disintermediation Engine.

Inspects all outgoing chat messages across REST APIs and WebSockets for phone numbers,
obfuscated spoken/emoji digits, emails, UPI payment handles, and external chat links.
Prevents platform escrow bypass and logs masked alerts for admin trust & safety review.
"""

import re
from typing import Any, Dict, List, Optional

from django.core.exceptions import ValidationError


DIGIT_WORDS = {
    'zero': '0',
    'oh': '0',
    'one': '1',
    'two': '2',
    'three': '3',
    'four': '4',
    'five': '5',
    'six': '6',
    'seven': '7',
    'eight': '8',
    'nine': '9',
}

EMOJI_DIGITS = {
    '0️⃣': '0',
    '1️⃣': '1',
    '2️⃣': '2',
    '3️⃣': '3',
    '4️⃣': '4',
    '5️⃣': '5',
    '6️⃣': '6',
    '7️⃣': '7',
    '8️⃣': '8',
    '9️⃣': '9',
}

PHONE_REGEX = re.compile(r'(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,5}\)?[\s.-]?){2,4}\d{3,5}')
EMAIL_REGEX = re.compile(r'[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}', re.IGNORECASE)
OBFUSCATED_EMAIL_REGEX = re.compile(
    r'\b[a-z0-9._%+-]+\s*(?:\(|\[)?at(?:\)|\])?\s*(?:gmail|yahoo|outlook|hotmail|icloud|proton)\s*(?:\(|\[)?dot(?:\)|\])?\s*[a-z]{2,}\b',
    re.IGNORECASE,
)
UPI_REGEX = re.compile(
    r'[a-z0-9._-]+@(?:okaxis|okicici|okhdfcbank|oksbi|ybl|ibl|axl|paytm|upi|apl)\b|\b(?:gpay|google\s*pay|phonepe|paytm\s*(?:me|number)|upi\s*id)\b',
    re.IGNORECASE,
)
MESSENGER_REGEX = re.compile(
    r'(?:wa\.me/|t\.me/|chat\.whatsapp\.com|whatsapp\s*(?:me|no|num|number|\+|:)|telegram\s*(?:me|id|@)|call\s*(?:me|on|at)\s*(?:this|my)?\s*(?:no|num|number)?|dm\s*(?:me\s*)?(?:on|at)\s*(?:ig|insta|instagram))',
    re.IGNORECASE,
)
DIGIT_WORD_PATTERN = re.compile(
    r'\b(zero|oh|one|two|three|four|five|six|seven|eight|nine)\b',
    re.IGNORECASE,
)

VIOLATION_LABELS = {
    'PHONE_NUMBER': 'phone/mobile number',
    'OBFUSCATED_CONTACT': 'obfuscated phone number',
    'EMAIL_ADDRESS': 'email address',
    'UPI_PAYMENT': 'direct UPI/payment detail',
    'EXTERNAL_MESSENGER': 'external chat/WhatsApp link',
}


def _normalize_obfuscated_digits(text: str) -> str:
    """
    Convert emoji digits and spelled-out number words into raw ASCII digits for detection.

    :param text: Raw message string.
    :return: Normalized lowercase string with digit words/emojis replaced.
    """
    normalized = text.lower()
    for emoji, digit in EMOJI_DIGITS.items():
        normalized = normalized.replace(emoji, digit)
    normalized = DIGIT_WORD_PATTERN.sub(
        lambda m: DIGIT_WORDS.get(m.group(0).lower(), m.group(0)),
        normalized,
    )
    return normalized


def detect_contact_leakage(raw_text: str) -> Dict[str, Any]:
    """
    Scan chat text for mobile numbers, obfuscated digits, emails, UPI handles, or off-platform links.

    :param raw_text: Incoming message body string.
    :return: Dictionary containing 'is_blocked', 'violations', and 'reason'.
    """
    text = (raw_text or '').strip()
    if not text:
        return {'is_blocked': False, 'violations': [], 'reason': ''}

    violations: List[str] = []

    # Step 1: Detect direct, spaced, or dashed phone number patterns (8-15 digits)
    for match in PHONE_REGEX.finditer(text):
        snippet = match.group(0).strip()
        digits_only = re.sub(r'\D', '', snippet)
        looks_like_currency_or_year = snippet.startswith(('₹', '$', '€', '£')) or (
            len(digits_only) <= 7 and '+' not in snippet
        )
        if not looks_like_currency_or_year and 8 <= len(digits_only) <= 15:
            violations.append('PHONE_NUMBER')
            break

    # Step 2: Detect obfuscated spoken/emoji digit sequences (e.g. 'nine eight seven...')
    if 'PHONE_NUMBER' not in violations:
        normalized = _normalize_obfuscated_digits(text)
        compressed = re.sub(r'[^0-9a-z]', '', normalized, flags=re.IGNORECASE)
        if re.search(r'\d{8,}', compressed):
            violations.append('OBFUSCATED_CONTACT')

    # Step 3: Detect email addresses and 'at gmail dot com' patterns
    if EMAIL_REGEX.search(text) or OBFUSCATED_EMAIL_REGEX.search(text):
        violations.append('EMAIL_ADDRESS')

    # Step 4: Detect direct UPI handles & off-platform payment terms
    if UPI_REGEX.search(text):
        violations.append('UPI_PAYMENT')

    # Step 5: Detect off-platform messenger links and call solicitations
    if MESSENGER_REGEX.search(text):
        violations.append('EXTERNAL_MESSENGER')

    if not violations:
        return {'is_blocked': False, 'violations': [], 'reason': ''}

    primary_label = VIOLATION_LABELS.get(violations[0], 'contact details')
    return {
        'is_blocked': True,
        'violations': violations,
        'reason': (
            f"Sharing {primary_label} in chat is blocked for Escrow protection. "
            "Keep negotiations inside Influencers.com until milestone lock."
        ),
    }


def mask_sensitive_preview(raw_text: str) -> str:
    """
    Redact raw digits and email/UPI handles before storing a snippet for staff moderation.

    :param raw_text: Raw message text triggering the guard.
    :return: Privacy-safe excerpt up to 280 characters.
    """
    masked = re.sub(r'\d{4,}', '****', raw_text or '')
    masked = re.sub(r'[a-z0-9._%+-]+@[a-z0-9.-]+', '[redacted-handle]', masked, flags=re.IGNORECASE)
    return masked.strip()[:280]


def validate_message_or_raise_and_flag(
    *,
    sender,
    body: str,
    inquiry=None,
    portal: Optional[str] = None,
) -> None:
    """
    Validate an outgoing chat message against contact-leakage policies.
    If a violation is detected, records a masked ChatSafetyAlert + AuditLog entry
    and raises ValidationError to abort message persistence.

    :param sender: Authenticated User attempting to send the message.
    :param body: Message textual body.
    :param inquiry: Target Inquiry entity (optional).
    :param portal: Explicit portal string ('CREATOR_HUB' or 'BUSINESS_SUITE').
    :return: None
    :raises ValidationError: If off-platform contact or payment leakage is detected.
    """
    from apps.campaigns.models import ChatSafetyAlert, SafetyAlertPortal
    from apps.common.api.v1.services import record_audit_log

    # Step 1: Run deterministic contact-leakage detection
    scan = detect_contact_leakage(body)
    if not scan['is_blocked']:
        return

    # Step 2: Determine portal origin based on explicit arg or sender profile
    resolved_portal = portal
    if not resolved_portal:
        if hasattr(sender, 'business_profile'):
            resolved_portal = SafetyAlertPortal.BUSINESS_SUITE
        else:
            resolved_portal = SafetyAlertPortal.CREATOR_HUB

    masked_excerpt = mask_sensitive_preview(body)

    # Step 3: Persist masked moderation alert (never store unmasked PII)
    alert = ChatSafetyAlert.objects.create(
        inquiry=inquiry,
        sender=sender,
        portal=resolved_portal,
        violations=scan['violations'],
        masked_snippet=masked_excerpt,
    )

    # Step 4: Write immutable compliance audit log
    try:
        record_audit_log(
            admin=sender,
            action='CHAT_CONTACT_BLOCKED',
            entity='ChatSafetyAlert',
            entity_id=str(alert.id),
            result='BLOCKED',
            reason=f"Blocked {', '.join(scan['violations'])} in inquiry thread.",
        )
    except Exception:
        pass

    # Step 5: Abort send operation
    raise ValidationError(scan['reason'])

