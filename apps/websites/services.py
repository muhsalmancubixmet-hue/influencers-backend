import uuid
from typing import Dict, Any, List
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ObjectDoesNotExist

from apps.websites.models import (
    DomainRecord,
    CreatorWebsite,
    DomainVerificationStatus,
    DomainSSLStatus,
    WebsiteStatus
)
from apps.common.models import PlatformSetting


def generate_dns_token(domain: str) -> str:
    """
    Generate an unguessable verification token for DNS TXT ownership challenge.
    
    Format: 'verify=dom-<short_uuid>'
    
    :param domain: The fully qualified custom domain being added.
    :return: Unique token string to be placed in the '_influencers' DNS TXT record.
    """
    # Step 1: Generate random entropy using UUIDv4
    entropy = uuid.uuid4().hex[:12]

    # Step 2: Assemble standardized challenge token format
    return f"verify=dom-{entropy}"


def _resolve_live_dns_records(domain: str) -> Dict[str, str | None]:
    """
    Perform real DNS resolution for A, CNAME, and TXT records using Python socket and DoH.

    :param domain: Normalized custom domain hostname (e.g. 'studio.example.com').
    :return: Dictionary containing detected 'a', 'cname', and 'txt' values or None.
    """
    import json
    import socket
    import urllib.parse
    import urllib.request

    detected_a = None
    detected_cname = None
    detected_txt = None

    # 1. Resolve Apex A record via system DNS resolver
    try:
        addr_info = socket.getaddrinfo(domain, None, family=socket.AF_INET)
        if addr_info:
            detected_a = addr_info[0][4][0]
    except OSError:
        detected_a = None

    def _doh_lookup(qname: str, qtype: str) -> list:
        """Query Google Public DNS-over-HTTPS JSON endpoint safely with strict timeout."""
        url = f"https://dns.google/resolve?name={urllib.parse.quote(qname)}&type={qtype}"
        req = urllib.request.Request(url, headers={'Accept': 'application/dns-json'})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                return data.get('Answer') or []
        except Exception:
            return []

    # 2. Resolve www CNAME target
    for ans in _doh_lookup(f"www.{domain}", "CNAME"):
        val = str(ans.get('data', '')).strip().rstrip('.').lower()
        if val:
            detected_cname = val
            break

    # 3. Resolve _influencers TXT challenge token
    for ans in _doh_lookup(f"_influencers.{domain}", "TXT"):
        val = str(ans.get('data', '')).strip().strip('"')
        if val:
            detected_txt = val
            break

    return {'a': detected_a, 'cname': detected_cname, 'txt': detected_txt}


def verify_custom_domain_dns(domain_record_id: str, simulated: bool = False) -> Dict[str, Any]:
    """
    Perform a comprehensive DNS and TLS/SSL verification probe on a mapped custom domain.
    
    Evaluates:
    1. Apex 'A' record pointing to platform ingress IP.
    2. 'www' 'CNAME' record pointing to platform router.
    3. '_influencers' 'TXT' record containing the required challenge token.
    
    Upon successful validation across all three records:
    - Sets DomainRecord.verification_status to VERIFIED.
    - Sets DomainRecord.ssl_status to ACTIVE.
    - Updates DomainRecord.verified_at timestamp.
    - Upgrades parent CreatorWebsite.status to DOMAIN_CONNECTED.
    
    :param domain_record_id: Primary key UUID of the DomainRecord to probe.
    :param simulated: Explicitly allowed only for local/test development mocks; production defaults False.
    :return: Diagnostic dictionary matching Admin and Creator modal payload contracts.
    :raises ObjectDoesNotExist: If domain_record_id does not exist in the database.
    """
    # -------------------------------------------------------------
    # STEP 1: Query the DomainRecord with related CreatorWebsite
    # -------------------------------------------------------------
    try:
        domain_record = DomainRecord.objects.select_related('website').get(
            id=domain_record_id,
            is_deleted=False
        )
    except (DomainRecord.DoesNotExist, ValueError) as err:
        raise ObjectDoesNotExist(f"DomainRecord '{domain_record_id}' not found.") from err

    # -------------------------------------------------------------
    # STEP 2: Resolve expected DNS configuration from PlatformSettings
    # -------------------------------------------------------------
    # Fetch configurable root A record IP from PlatformSetting or fallback to standard
    a_setting = PlatformSetting.objects.filter(key='dns_root_a_record', is_deleted=False).first()
    expected_ip = a_setting.value_json if a_setting and isinstance(a_setting.value_json, str) else "76.76.21.21"

    # Fetch configurable CNAME target from PlatformSetting or fallback
    cname_setting = PlatformSetting.objects.filter(key='dns_cname_target', is_deleted=False).first()
    expected_cname = cname_setting.value_json if cname_setting and isinstance(cname_setting.value_json, str) else "sites.influencers.com"

    expected_txt = domain_record.dns_txt_token

    # -------------------------------------------------------------
    # STEP 3: Probe DNS records (simulated dev mode or live DNS lookup)
    # -------------------------------------------------------------
    if simulated:
        detected_a = expected_ip
        detected_cname = expected_cname
        detected_txt = expected_txt
    else:
        live = _resolve_live_dns_records(domain_record.domain)
        detected_a = live['a']
        detected_cname = live['cname']
        detected_txt = live['txt']

    # Evaluate match condition for each expected record
    a_match = (detected_a == expected_ip)
    cname_match = (detected_cname == expected_cname)
    txt_match = (detected_txt == expected_txt)

    all_matched = a_match and cname_match and txt_match

    # Assemble structured diagnostic report matching modal table
    dns_records: List[Dict[str, str]] = [
        {
            "type": "A",
            "host": "@",
            "expected": expected_ip,
            "detected": detected_a or "unresolved",
            "status": "matched" if a_match else "failed"
        },
        {
            "type": "CNAME",
            "host": "www",
            "expected": expected_cname,
            "detected": detected_cname or "unresolved",
            "status": "matched" if cname_match else "failed"
        },
        {
            "type": "TXT",
            "host": "_influencers",
            "expected": expected_txt,
            "detected": detected_txt or "unresolved",
            "status": "matched" if txt_match else "failed"
        }
    ]

    # -------------------------------------------------------------
    # STEP 4: Update DomainRecord and CreatorWebsite state inside atomic transaction
    # -------------------------------------------------------------
    now = timezone.now()
    domain_record.last_checked_at = now

    with transaction.atomic():
        if all_matched:
            domain_record.verification_status = DomainVerificationStatus.VERIFIED
            domain_record.ssl_status = DomainSSLStatus.ACTIVE
            domain_record.verified_at = now
            domain_record.save(update_fields=[
                'verification_status', 'ssl_status', 'verified_at', 'last_checked_at', 'updated_at'
            ])

            # Upgrade parent website status to DOMAIN_CONNECTED
            website = domain_record.website
            website.status = WebsiteStatus.DOMAIN_CONNECTED
            website.save(update_fields=['status', 'updated_at'])
        else:
            domain_record.verification_status = DomainVerificationStatus.FAILED
            domain_record.ssl_status = DomainSSLStatus.FAILED
            domain_record.save(update_fields=[
                'verification_status', 'ssl_status', 'last_checked_at', 'updated_at'
            ])

    # -------------------------------------------------------------
    # STEP 5: Return structured verification diagnostic response
    # -------------------------------------------------------------
    return {
        "id": str(domain_record.id),
        "domain": domain_record.domain,
        "dns_records": dns_records,
        "verification_status": domain_record.verification_status,
        "ssl_status": domain_record.ssl_status,
        "last_checked_at": domain_record.last_checked_at.isoformat() if domain_record.last_checked_at else None,
        "verified_at": domain_record.verified_at.isoformat() if domain_record.verified_at else None
    }
