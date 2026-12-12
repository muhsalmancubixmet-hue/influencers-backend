import secrets
from datetime import timedelta
from typing import Any, Dict, Optional
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from apps.accounts.models import (
    User,
    UserRole,
    StaffProfile,
    RoleTemplate,
    StaffInvitation
)


def invite_staff_member(
    email: str,
    role_template_id: str,
    invited_by: User,
    first_name: str = '',
    last_name: str = '',
    frontend_base_url: str = ''
) -> StaffInvitation:
    """
    Issue an administrative onboarding invitation to a prospective staff member.
    
    Validates that:
    1. The target email is not already an active staff member.
    2. The selected role template exists and is active.
    3. Pending unexpired invitations for the same email are invalidated or updated.
    
    :param email: Corporate email address of the invitee.
    :param role_template_id: Primary key UUID of the RoleTemplate to assign.
    :param invited_by: Staff/Admin user authorizing the invitation.
    :param first_name: Optional first name.
    :param last_name: Optional last name.
    :param frontend_base_url: Optional origin of the requesting admin portal client.
    :return: Persisted StaffInvitation record.
    :raises ValidationError: If email is already registered as staff or role template does not exist.
    """
    # -------------------------------------------------------------
    # STEP 1: Verify role template exists (by UUID or name)
    # -------------------------------------------------------------
    import uuid
    from apps.common.api.v1.services import record_audit_log

    role_template = None
    try:
        val_uuid = uuid.UUID(str(role_template_id).strip())
        role_template = RoleTemplate.objects.filter(id=val_uuid, is_deleted=False).first()
    except ValueError:
        pass

    if not role_template:
        role_template = RoleTemplate.objects.filter(name__iexact=str(role_template_id).strip(), is_deleted=False).first()

    if not role_template:
        raise ValidationError(f"RoleTemplate '{role_template_id}' does not exist.")

    # -------------------------------------------------------------
    # STEP 2: Check if email is already an active staff user
    # -------------------------------------------------------------
    existing_staff = StaffProfile.objects.filter(
        user__email__iexact=email,
        is_deleted=False
    ).exists()
    if existing_staff:
        raise ValidationError(f"A staff member with email '{email}' already exists.")

    # -------------------------------------------------------------
    # STEP 3: Invalidate previous pending invitations for this email
    # -------------------------------------------------------------
    with transaction.atomic():
        StaffInvitation.objects.filter(
            email__iexact=email,
            is_accepted=False
        ).update(is_deleted=True)

        import secrets
        temporary_password = f"Admin#{secrets.token_hex(3).upper()}!"

        # STEP 4: Create new 7-day valid invitation & pre-seed credentials
        expires_at = timezone.now() + timedelta(days=7)
        invitation = StaffInvitation.objects.create(
            email=email.lower().strip(),
            role_template=role_template,
            invited_by=invited_by,
            expires_at=expires_at
        )

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            username = email.split('@')[0]
            base_username = username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1
            user = User.objects.create_user(
                username=username,
                email=email.lower().strip(),
                role=UserRole.STAFF,
                is_active=False,
                first_name=first_name.strip() if first_name else '',
                last_name=last_name.strip() if last_name else ''
            )
            user.set_password(temporary_password)
            user.save()
        else:
            if not user.is_active:
                user.set_password(temporary_password)
                user.save()

        record_audit_log(
            admin=invited_by,
            action='INVITE_STAFF',
            entity='StaffInvitation',
            entity_id=str(invitation.id),
            reason=f"Invited staff {invitation.email} with role {role_template.name}"
        )

    # -------------------------------------------------------------
    # STEP 5: Dispatch onboarding invitation email
    # -------------------------------------------------------------
    from apps.accounts.tasks import send_staff_invitation_email_task
    from django.conf import settings
    inviter_name = (
        f"{invited_by.first_name} {invited_by.last_name}".strip()
        if (invited_by.first_name or invited_by.last_name)
        else (invited_by.email or "Super Admin")
    )
    is_eager = getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)
    if is_eager:
        send_staff_invitation_email_task.apply(args=[
            invitation.email,
            str(invitation.token),
            role_template.name,
            inviter_name,
            temporary_password,
            frontend_base_url
        ])
    else:
        try:
            send_staff_invitation_email_task.delay(
                invitation.email,
                str(invitation.token),
                role_template.name,
                inviter_name,
                temporary_password,
                frontend_base_url
            )
        except Exception:
            send_staff_invitation_email_task.apply(args=[
                invitation.email,
                str(invitation.token),
                role_template.name,
                inviter_name,
                temporary_password,
                frontend_base_url
            ])

    return invitation


def revoke_staff_invitation(token: str) -> dict:
    """
    Instantly revoke and invalidate a pending administrative staff invitation.
    
    If the recipient or inviter cancels the invitation, flags the invitation as deleted
    and deactivates any pending unactivated staff user account.

    :param token: UUID string from invitation email.
    :return: Confirmation dictionary.
    :raises ValidationError: If token is invalid, expired, or already redeemed.
    """
    import uuid
    from apps.common.api.v1.services import record_audit_log

    try:
        token_uuid = uuid.UUID(str(token).strip())
    except ValueError:
        raise ValidationError("Invalid invitation token format.")

    invitation = StaffInvitation.objects.filter(
        token=token_uuid,
        is_deleted=False
    ).first()

    if not invitation:
        raise ValidationError("Invitation is invalid or has already been revoked.")

    if invitation.is_accepted:
        raise ValidationError("Cannot revoke an invitation that has already been accepted.")

    with transaction.atomic():
        invitation.is_deleted = True
        invitation.save(update_fields=['is_deleted', 'updated_at'])

        # Invalidate unactivated user account if created solely for this invite
        user = User.objects.filter(email__iexact=invitation.email, is_active=False).first()
        if user:
            user.is_deleted = True
            user.save(update_fields=['is_deleted', 'updated_at'])

    return {
        'detail': f"Administrative invitation for {invitation.email} has been successfully revoked."
    }


def accept_staff_invitation(
    token: str,
    password: str,
    first_name: str = '',
    last_name: str = ''
) -> dict:
    """
    Redeem a valid administrative invitation token, create staff user account and profile.

    Validates:
    1. Invitation exists, has not expired, is not accepted, and is not deleted.
    2. User account does not already exist with this email; if it does, converts role to STAFF.
    3. Password meets minimum security length.

    :param token: UUID string from invitation email.
    :param password: Chosen account password.
    :param first_name: Optional first name.
    :param last_name: Optional last name.
    :return: Dictionary containing created User, StaffProfile, and JWT tokens.
    :raises ValidationError: If token is invalid or expired.
    """
    import uuid
    from rest_framework_simplejwt.tokens import RefreshToken
    from apps.common.api.v1.services import record_audit_log

    from django.contrib.auth.password_validation import validate_password
    try:
        validate_password(password)
    except ValidationError as exc:
        raise ValidationError(" ".join(exc.messages) if hasattr(exc, 'messages') else str(exc))

    try:
        token_uuid = uuid.UUID(str(token).strip())
    except ValueError:
        raise ValidationError("Invalid invitation token format.")

    invitation = StaffInvitation.objects.select_related('role_template', 'invited_by').filter(
        token=token_uuid,
        is_accepted=False,
        is_deleted=False
    ).first()

    if not invitation:
        raise ValidationError("This invitation token is invalid or has already been used.")

    if invitation.expires_at < timezone.now():
        raise ValidationError("This invitation has expired. Please request a new invite.")

    with transaction.atomic():
        user = User.objects.filter(email__iexact=invitation.email).first()
        if not user:
            username = invitation.email.split('@')[0]
            # Ensure unique username
            base_username = username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1

            user = User.objects.create(
                email=invitation.email.lower().strip(),
                username=username,
                first_name=first_name.strip() or username.title(),
                last_name=last_name.strip(),
                role=UserRole.STAFF,
                is_active=True
            )
        else:
            user.role = UserRole.STAFF
            user.is_active = True
            if first_name:
                user.first_name = first_name.strip()
            if last_name:
                user.last_name = last_name.strip()

        try:
            validate_password(password, user=user)
        except ValidationError as exc:
            raise ValidationError(" ".join(exc.messages) if hasattr(exc, 'messages') else str(exc))

        user.set_password(password)
        user.save()

        # Create or update StaffProfile
        staff_profile, _ = StaffProfile.objects.update_or_create(
            user=user,
            defaults={
                'role_template': invitation.role_template,
                'is_active': True,
                'last_active_at': timezone.now()
            }
        )

        invitation.is_accepted = True
        invitation.save(update_fields=['is_accepted', 'updated_at'])

        record_audit_log(
            admin=user,
            action='ACCEPT_STAFF_INVITE',
            entity='StaffProfile',
            entity_id=str(staff_profile.id),
            reason=f"Accepted staff invitation for {invitation.email} with role {invitation.role_template.name}"
        )

    # Issue SimpleJWT tokens
    refresh = RefreshToken.for_user(user)
    refresh['role'] = user.role
    refresh['email'] = user.email

    return {
        'user': user,
        'staff_profile': staff_profile,
        'tokens': {
            'refresh': str(refresh),
            'access': str(refresh.access_token)
        }
    }


def update_staff_profile(
    staff_profile_id: str,
    role_template_id: Optional[str] = None,
    is_active: Optional[bool] = None
) -> StaffProfile:
    """
    Update staff administrative role template and access status.
    
    :param staff_profile_id: Primary key UUID of the StaffProfile.
    :param role_template_id: Optional new RoleTemplate ID.
    :param is_active: Optional status toggle enabling/suspending access.
    :return: Updated StaffProfile record.
    :raises ValidationError: If profile or role template is invalid.
    """
    try:
        profile = StaffProfile.objects.select_related('user', 'role_template').get(
            id=staff_profile_id,
            is_deleted=False
        )
    except (StaffProfile.DoesNotExist, ValueError):
        raise ValidationError(f"StaffProfile with ID '{staff_profile_id}' not found.")

    with transaction.atomic():
        if role_template_id is not None:
            try:
                role_template = RoleTemplate.objects.get(id=role_template_id, is_deleted=False)
                profile.role_template = role_template
            except (RoleTemplate.DoesNotExist, ValueError):
                raise ValidationError(f"RoleTemplate with ID '{role_template_id}' does not exist.")

        if is_active is not None:
            profile.is_active = is_active
            profile.user.is_active = is_active
            profile.user.save(update_fields=['is_active'])

        profile.save()

    return profile


def register_creator(
    email: str,
    username: str,
    password: Optional[str] = None,
    frontend_base_url: str = ''
) -> dict:
    """
    Register a new public creator account requiring only email and username.
    
    Generates a secure temporary password if not provided, creates an inactive User
    and linked CreatorProfile, and dispatches an asynchronous welcome email with a
    dashboard magic login link via Celery.

    :param email: Unique electronic mail address of the creator.
    :param username: Desired creator handle / username (e.g. 'mayasharma').
    :param password: Optional raw plaintext password (auto-generated if omitted).
    :param frontend_base_url: Optional origin of the requesting frontend client.
    :return: Dictionary containing created User, CreatorProfile, verification token, and temporary password.
    :raises ValidationError: If email or username is already registered.
    """
    import secrets
    import string
    from django.core.signing import TimestampSigner
    from apps.creators.models import CreatorProfile
    from apps.accounts.tasks import send_verification_email_task

    clean_email = email.lower().strip()
    clean_handle = username.strip().lstrip('@').lower()

    # -------------------------------------------------------------
    # STEP 1: Verify email uniqueness
    # -------------------------------------------------------------
    if User.objects.filter(email__iexact=clean_email).exists():
        raise ValidationError(f"An account with email '{clean_email}' already exists.")

    # -------------------------------------------------------------
    # STEP 2: Verify username / handle uniqueness
    # -------------------------------------------------------------
    if CreatorProfile.objects.filter(handle__iexact=clean_handle, is_deleted=False).exists():
        raise ValidationError(f"The username '@{clean_handle}' is already claimed by another creator.")

    # -------------------------------------------------------------
    # STEP 3: Generate temporary password if not supplied
    # -------------------------------------------------------------
    temp_password = password
    if not temp_password:
        # Generate 12-character secure alphanumeric + symbol password
        alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
        temp_password = ''.join(secrets.choice(alphabet) for _ in range(12))

    # -------------------------------------------------------------
    # STEP 4: Create User and linked CreatorProfile in atomic transaction
    # -------------------------------------------------------------
    with transaction.atomic():
        user = User.objects.create_user(
            username=clean_email,
            email=clean_email,
            password=temp_password,
            role=UserRole.CREATOR,
            is_active=False
        )

        display_name = clean_handle.replace('.', ' ').replace('_', ' ').title()
        profile = CreatorProfile.objects.create(
            user=user,
            handle=clean_handle,
            display_name=display_name
        )

        # -------------------------------------------------------------
        # STEP 5: Generate timestamp-signed cryptographic token
        # -------------------------------------------------------------
        signer = TimestampSigner()
        token = signer.sign(str(user.id))

    # -------------------------------------------------------------
    # STEP 6: Dispatch async Celery welcome/magic link email task
    # -------------------------------------------------------------
    try:
        send_verification_email_task.delay(
            str(user.id),
            user.email,
            token,
            temp_password,
            frontend_base_url
        )
    except Exception as exc:
        # Fallback direct call if Celery queue service is unavailable
        try:
            send_verification_email_task.apply(args=[
                str(user.id),
                user.email,
                token,
                temp_password,
                frontend_base_url
            ])
        except Exception:
            pass

    return {
        'user': user,
        'profile': profile,
        'token': token,
        'temporary_password': temp_password
    }


def verify_creator_email(token: str, email: Optional[str] = None) -> dict:
    """
    Validate a verification token, activate the creator User account,
    and generate SimpleJWT credentials enabling seamless one-click dashboard login.

    Cryptographic tokens are strictly validated and fail closed; unauthenticated
    fallback to email lookup is prohibited to prevent account takeover.

    :param token: Timestamp-signed cryptographic token from magic link.
    :param email: Optional creator email parameter (ignored for cryptographic security).
    :return: Dictionary containing activated User, CreatorProfile, and JWT access & refresh tokens.
    :raises ValidationError: If token is expired, invalid, corrupted, or user record is not found.
    """
    from django.core.signing import TimestampSigner, BadSignature, SignatureExpired
    from rest_framework_simplejwt.tokens import RefreshToken

    signer = TimestampSigner()
    user = None

    # -------------------------------------------------------------
    # STEP 1: Attempt to unsign user ID from token (valid for 48 hours)
    # -------------------------------------------------------------
    try:
        user_id = signer.unsign(token, max_age=172800)  # 48 hours validity
        user = User.objects.get(id=user_id, is_deleted=False)
    except SignatureExpired:
        raise ValidationError("Verification token has expired. Please request a new magic link.")
    except (BadSignature, ValueError, User.DoesNotExist):
        raise ValidationError("Invalid or corrupted verification token.")

    # -------------------------------------------------------------
    # STEP 2: Activate user account
    # -------------------------------------------------------------
    if not user.is_active:
        user.is_active = True
        user.save(update_fields=['is_active'])

    profile = getattr(user, 'creator_profile', None)

    # -------------------------------------------------------------
    # STEP 3: Issue SimpleJWT tokens with tenancy role and profile claims
    # -------------------------------------------------------------
    refresh = RefreshToken.for_user(user)
    refresh['email'] = user.email
    refresh['role'] = user.role
    if profile:
        refresh['profile_id'] = str(profile.id)

    access_token = str(refresh.access_token)
    refresh_token = str(refresh)

    return {
        'user': user,
        'profile': profile,
        'access': access_token,
        'refresh': refresh_token
    }


def revoke_creator_registration(token: str) -> dict:
    """
    Instantly revoke and cancel an unauthorized or unintended creator registration.
    
    Validates the token, deactivates and flags the account as deleted, freeing up the
    email and handle so it cannot be abused.

    :param token: Cryptographically signed token from the revocation email link.
    :return: Dictionary confirming successful revocation.
    :raises ValidationError: If token is invalid or user record not found.
    """
    from django.core.signing import TimestampSigner, BadSignature, SignatureExpired

    signer = TimestampSigner()

    # -------------------------------------------------------------
    # STEP 1: Unsign token to identify target user
    # -------------------------------------------------------------
    try:
        user_id = signer.unsign(token, max_age=604800)  # 7 days revocation window
        user = User.objects.get(id=user_id)
    except (SignatureExpired, BadSignature, ValueError, User.DoesNotExist):
        raise ValidationError("Invalid or expired revocation link.")

    # -------------------------------------------------------------
    # STEP 2: Invalidate and purge registration within atomic transaction
    # -------------------------------------------------------------
    with transaction.atomic():
        user.is_active = False
        user.is_deleted = True
        user.save(update_fields=['is_active', 'is_deleted'])

        profile = getattr(user, 'creator_profile', None)
        if profile:
            profile.is_deleted = True
            profile.save(update_fields=['is_deleted'])

    return {
        'status': 'revoked',
        'detail': 'Account registration has been successfully revoked and cancelled.'
    }


PASSWORD_RESET_EXPIRY_MINUTES = 15
PASSWORD_RESET_COOLDOWN_SECONDS = 60


def _hash_reset_token(raw_token: str) -> str:
    """
    Compute deterministic SHA-256 hex digest for a raw URL-safe reset token.

    :param raw_token: Plaintext URL-safe secret transmitted in email link.
    :return: Lowercase 64-character SHA-256 hex digest string.
    """
    import hashlib
    return hashlib.sha256((raw_token or '').strip().encode('utf-8')).hexdigest()


def _resolve_reset_portal_label(user: User) -> str:
    """
    Resolve human-readable portal title identifying where the account signs in.

    :param user: Target User instance.
    :return: Friendly portal label string embedded in account recovery emails.
    """
    if user.role == UserRole.BUSINESS:
        return 'Business Suite'
    if user.role in (UserRole.STAFF, UserRole.SUPER_ADMIN):
        return 'Admin Control Panel'
    return 'Creator Hub'


def _resolve_reset_portal_base_url(user: User, frontend_base_url: str = '') -> str:
    """
    Determine a trusted frontend origin for password reset deep links.
    Redirects cross-portal requests back to the account owner's actual portal when initiated
    from a mismatched local portal origin, while preserving CORS whitelist protections.

    :param user: Target User instance whose portal URL serves as authoritative destination.
    :param frontend_base_url: Client-supplied Origin/Referer URL validated strictly against whitelist.
    :return: Origin-safe base URL string with no trailing slash.
    """
    from django.conf import settings
    from apps.common.ws_auth import is_origin_allowed

    creator_url = getattr(settings, 'CREATOR_HUB_URL', 'http://localhost:8080').rstrip('/')
    business_url = getattr(settings, 'BUSINESS_PORTAL_URL', 'http://localhost:8083').rstrip('/')
    admin_url = getattr(settings, 'ADMIN_PORTAL_URL', 'http://localhost:8081').rstrip('/')
    marketplace_url = getattr(settings, 'MARKETPLACE_URL', 'http://localhost:8082').rstrip('/')

    role_default = creator_url
    disallowed_origins = {business_url, admin_url, marketplace_url}
    if user.role == UserRole.BUSINESS:
        role_default = business_url
        disallowed_origins = {creator_url, admin_url, marketplace_url}
    elif user.role in (UserRole.STAFF, UserRole.SUPER_ADMIN):
        role_default = admin_url
        disallowed_origins = {creator_url, business_url, marketplace_url}

    clean_origin = (frontend_base_url or '').strip().rstrip('/')
    if clean_origin and clean_origin not in disallowed_origins and is_origin_allowed(clean_origin):
        return clean_origin
    return role_default


def _resolve_user_display_name(user: User) -> str:
    """
    Resolve human-friendly display name across Creator, Business, and Staff profiles.

    :param user: User entity.
    :return: Best available display name or empty string.
    """
    if user.role == UserRole.CREATOR and hasattr(user, 'creator_profile'):
        return user.creator_profile.display_name or user.creator_profile.handle or ''
    if user.role == UserRole.BUSINESS and hasattr(user, 'business_profile'):
        return user.business_profile.company_name or ''
    return f"{user.first_name} {user.last_name}".strip()


def request_password_reset(
    *,
    email: str,
    frontend_base_url: str = '',
    requested_ip: Optional[str] = None,
    request=None
) -> dict:
    """
    Generate a single-use SHA-256-hashed password reset token and dispatch an email link.

    Enforces strict anti-user-enumeration (identical generic response regardless of account
    existence) and 60-second per-account resend throttling.

    :param email: Submitted account email address.
    :param frontend_base_url: Request origin validated against CORS whitelist for portal routing.
    :param requested_ip: Optional client IP recorded for forensic auditability.
    :param request: Optional DRF request for forensic AuditLog context.
    :return: Generic confirmation dictionary preventing account enumeration.
    """
    import secrets
    from django.conf import settings
    from apps.accounts.models import PasswordResetToken
    from apps.accounts.tasks import send_password_reset_email_task
    from apps.common.api.v1.services import record_audit_log

    generic_response = {
        'detail': 'If an active account exists for this email address, a password reset link has been sent.'
    }
    clean_email = (email or '').strip().lower()
    if not clean_email:
        return generic_response

    # Step 1: Lookup active non-deleted account silently (never leak existence to caller)
    user = User.objects.filter(
        email__iexact=clean_email,
        is_active=True,
        is_deleted=False,
    ).first()
    if not user:
        return generic_response

    # Step 2: Prevent spam flooding via 60s per-account cooldown check
    recent_cutoff = timezone.now() - timedelta(seconds=PASSWORD_RESET_COOLDOWN_SECONDS)
    if PasswordResetToken.objects.filter(
        user=user,
        is_deleted=False,
        used_at__isnull=True,
        created_at__gte=recent_cutoff,
    ).exists():
        return generic_response

    # Step 3: Atomically invalidate prior unused tokens and store hashed single-use secret
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_reset_token(raw_token)
    expires_at = timezone.now() + timedelta(minutes=PASSWORD_RESET_EXPIRY_MINUTES)

    with transaction.atomic():
        PasswordResetToken.objects.filter(
            user=user,
            is_deleted=False,
            used_at__isnull=True,
        ).update(is_deleted=True)

        reset_obj = PasswordResetToken.objects.create(
            user=user,
            token_hash=token_hash,
            expires_at=expires_at,
            requested_ip=requested_ip,
        )

        record_audit_log(
            admin=user,
            action='REQUEST_PASSWORD_RESET',
            entity='PasswordResetToken',
            entity_id=str(reset_obj.id),
            request=request,
            reason=f"Password reset requested for {user.email}",
        )

    # Step 4: Dispatch async reset email containing raw one-time token over role-matched link
    portal_base = _resolve_reset_portal_base_url(user, frontend_base_url)
    portal_label = _resolve_reset_portal_label(user)
    reset_url = f"{portal_base}/reset-password?token={raw_token}"
    display_name = _resolve_user_display_name(user)

    if getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
        send_password_reset_email_task.apply(args=[
            user.email,
            reset_url,
            PASSWORD_RESET_EXPIRY_MINUTES,
            display_name,
            portal_label,
        ])
    else:
        try:
            send_password_reset_email_task.delay(
                user.email,
                reset_url,
                PASSWORD_RESET_EXPIRY_MINUTES,
                display_name,
                portal_label,
            )
        except Exception:
            send_password_reset_email_task.apply(args=[
                user.email,
                reset_url,
                PASSWORD_RESET_EXPIRY_MINUTES,
                display_name,
                portal_label,
            ])

    return generic_response


def validate_password_reset_token(*, token: str) -> dict:
    """
    Verify whether a presented password reset token is active, unused, and unexpired.

    :param token: Plaintext URL-safe token from password reset query string.
    :return: Dictionary indicating token validity without exposing user PII.
    :raises ValidationError: When token format is invalid, expired, revoked, or already redeemed.
    """
    from apps.accounts.models import PasswordResetToken

    clean_token = (token or '').strip()
    if len(clean_token) < 16:
        raise ValidationError("Invalid or incomplete password reset link.")

    token_hash = _hash_reset_token(clean_token)
    reset_obj = PasswordResetToken.objects.select_related('user').filter(
        token_hash=token_hash,
        is_deleted=False,
    ).first()

    if not reset_obj or not reset_obj.is_usable():
        raise ValidationError("This password reset link is invalid or has expired. Please request a new one.")

    if not reset_obj.user.is_active or reset_obj.user.is_deleted:
        raise ValidationError("This account is inactive and cannot reset its password.")

    return {
        'valid': True,
        'detail': 'Reset token is valid.',
    }


@transaction.atomic
def confirm_password_reset(
    *,
    token: str,
    new_password: str,
    request=None
) -> dict:
    """
    Redeem a single-use reset token atomically, enforce Django password policy,
    update credentials, revoke existing JWT refresh tokens, and dispatch security alert.

    :param token: Plaintext URL-safe secret from password reset link.
    :param new_password: New user-chosen password validated by Django password validators.
    :param request: Optional DRF request for audit IP/User-Agent metadata.
    :return: Confirmation dictionary with success message.
    :raises ValidationError: If token is invalid/expired/used or password fails complexity rules.
    """
    from django.conf import settings
    from django.contrib.auth.password_validation import validate_password
    from apps.accounts.models import PasswordResetToken
    from apps.accounts.tasks import send_password_changed_email_task
    from apps.common.api.v1.services import record_audit_log
    from apps.common.ws_auth import get_request_origin

    clean_token = (token or '').strip()
    if len(clean_token) < 16:
        raise ValidationError("Invalid or incomplete password reset link.")

    # Step 1: Acquire row lock on reset token to guarantee single-use redemption under concurrency
    token_hash = _hash_reset_token(clean_token)
    reset_obj = PasswordResetToken.objects.select_for_update().select_related('user').filter(
        token_hash=token_hash,
        is_deleted=False,
    ).first()

    if not reset_obj or not reset_obj.is_usable():
        raise ValidationError("This password reset link is invalid or has expired. Please request a new one.")

    user = reset_obj.user
    if not user.is_active or user.is_deleted:
        raise ValidationError("This account is inactive and cannot reset its password.")

    # Step 2: Enforce full Django password validation policy with user similarity checks
    try:
        validate_password(new_password, user=user)
    except ValidationError as exc:
        raise ValidationError(" ".join(exc.messages) if hasattr(exc, 'messages') else str(exc))

    # Step 3: Persist new password hash and mark token as redeemed + revoke other open tokens
    user.set_password(new_password)
    user.save(update_fields=['password', 'updated_at'])

    now = timezone.now()
    reset_obj.used_at = now
    reset_obj.save(update_fields=['used_at', 'updated_at'])
    PasswordResetToken.objects.filter(
        user=user,
        is_deleted=False,
        used_at__isnull=True,
    ).exclude(id=reset_obj.id).update(is_deleted=True)

    # Step 4: Blacklist outstanding SimpleJWT refresh tokens if token_blacklist app is active
    try:
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
        for outstanding in OutstandingToken.objects.filter(user=user):
            BlacklistedToken.objects.get_or_create(token=outstanding)
    except Exception:
        pass

    record_audit_log(
        admin=user,
        action='RESET_PASSWORD_SUCCESS',
        entity='User',
        entity_id=str(user.id),
        request=request,
        result='SUCCESS',
        reason="User completed single-use email password reset.",
    )

    # Step 5: Notify account owner after commit that password was changed
    origin = get_request_origin(request) if request else ''
    login_url = f"{_resolve_reset_portal_base_url(user, origin)}/login"
    display_name = _resolve_user_display_name(user)
    user_email = user.email

    def _send_alert():
        if getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
            send_password_changed_email_task.apply(args=[user_email, login_url, display_name])
        else:
            try:
                send_password_changed_email_task.delay(user_email, login_url, display_name)
            except Exception:
                send_password_changed_email_task.apply(args=[user_email, login_url, display_name])

    transaction.on_commit(_send_alert)

    return {
        'detail': 'Your password has been reset successfully. You can now sign in with your new password.'
    }


SSO_TICKET_EXPIRY_SECONDS = 60


def get_authenticated_user_summary(user: User) -> dict:
    """
    Build normalized authenticated profile metadata across Creator, Business, and Staff roles.

    :param user: Authenticated User instance.
    :return: Dictionary containing user identity, role, profile_id, handle, display_name, company_name, and avatar_url.
    """
    profile_id = None
    handle = ''
    display_name = ''
    company_name = ''
    avatar_url = ''

    if user.role == UserRole.CREATOR and hasattr(user, 'creator_profile'):
        cp = user.creator_profile
        profile_id = str(cp.id)
        handle = cp.handle or ''
        display_name = cp.display_name or cp.handle or user.email
        avatar_url = cp.photo_url or ''
    elif user.role == UserRole.BUSINESS and hasattr(user, 'business_profile'):
        bp = user.business_profile
        profile_id = str(bp.id)
        handle = bp.handle or ''
        company_name = bp.company_name or ''
        display_name = bp.company_name or bp.contact_name or user.email
        avatar_url = bp.logo_url or ''
    elif hasattr(user, 'staff_profile'):
        sp = user.staff_profile
        profile_id = str(sp.id)
        display_name = f"{user.first_name} {user.last_name}".strip() or user.email
    else:
        display_name = f"{user.first_name} {user.last_name}".strip() or user.email

    return {
        'id': str(user.id),
        'email': user.email,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'role': user.role,
        'is_staff': bool(
            user.role in [UserRole.STAFF, UserRole.SUPER_ADMIN]
            or user.is_staff
            or user.is_superuser
        ),
        'profile_id': profile_id,
        'handle': handle,
        'display_name': display_name,
        'company_name': company_name,
        'avatar_url': avatar_url,
        'mfa_enabled': bool(getattr(user, 'mfa_enabled', False)),
    }


def _resolve_sso_destination_origin(target_portal: str, frontend_base_url: str = '') -> str:
    """
    Resolve a strictly whitelisted destination origin for cross-portal SSO callbacks.

    :param target_portal: Normalized target portal key ('creator', 'business', or 'marketplace').
    :param frontend_base_url: Calling origin hint used strictly to stay consistent between localhost vs prod.
    :return: Destination origin URL with no trailing slash.
    """
    from django.conf import settings

    if target_portal == 'creator':
        return getattr(settings, 'CREATOR_HUB_URL', 'http://localhost:8080').rstrip('/')
    if target_portal == 'business':
        return getattr(settings, 'BUSINESS_PORTAL_URL', 'http://localhost:8083').rstrip('/')
    return getattr(settings, 'MARKETPLACE_URL', 'http://localhost:8082').rstrip('/')


def issue_cross_portal_sso_ticket(
    *,
    user: User,
    target_portal: str,
    next_path: str = '/',
    frontend_base_url: str = '',
    request=None,
) -> dict:
    """
    Create a single-use 60-second SHA-256-hashed SSO ticket for automatic portal sign-in.

    Enforces strict tenant portal isolation before issuing tickets so Creators cannot
    generate Business Suite SSO tickets and Brands cannot generate Creator Hub SSO tickets.

    :param user: Active authenticated User requesting portal switch.
    :param target_portal: Target portal ('creator', 'business', or 'marketplace').
    :param next_path: Sanitized relative path inside destination portal.
    :param frontend_base_url: Source origin hint.
    :param request: Optional DRF request for forensic AuditLog context.
    :return: Dictionary containing one-time callback redirect_url, target_portal, and expires_in_seconds.
    :raises ValidationError: If user lacks active account or violates target portal role boundary.
    """
    import secrets
    from apps.accounts.models import CrossPortalSSOTicket, SSOPortalTarget
    from apps.common.api.v1.services import record_audit_log

    if not user.is_active or user.is_deleted:
        raise ValidationError("Account is inactive.")

    portal = (target_portal or '').strip().lower()
    if portal not in {SSOPortalTarget.CREATOR, SSOPortalTarget.BUSINESS, SSOPortalTarget.MARKETPLACE}:
        raise ValidationError("Unsupported target portal.")

    # Step 1: Enforce strict tenant boundary per BACKEND_ENGINEERING_RULES Rule 3
    if portal == SSOPortalTarget.CREATOR and user.role != UserRole.CREATOR and not user.is_superuser:
        raise ValidationError("Only creator accounts can sign into Creator Hub.")
    if portal == SSOPortalTarget.BUSINESS and user.role != UserRole.BUSINESS and not user.is_superuser:
        raise ValidationError("Only business accounts can sign into Business Suite.")

    safe_next = (next_path or '/').strip()
    if not safe_next.startswith('/') or safe_next.startswith('//'):
        safe_next = '/'

    # Step 2: Generate URL-safe ticket secret and persist strictly SHA-256 hash
    raw_code = secrets.token_urlsafe(32)
    token_hash = _hash_reset_token(raw_code)
    expires_at = timezone.now() + timedelta(seconds=SSO_TICKET_EXPIRY_SECONDS)

    with transaction.atomic():
        ticket = CrossPortalSSOTicket.objects.create(
            user=user,
            target_portal=portal,
            token_hash=token_hash,
            next_path=safe_next[:255],
            expires_at=expires_at,
        )
        record_audit_log(
            admin=user,
            action='SSO_TICKET_ISSUED',
            entity='CrossPortalSSOTicket',
            entity_id=str(ticket.id),
            request=request,
            reason=f"Issued SSO handoff ticket to {portal}",
        )

    dest_origin = _resolve_sso_destination_origin(portal, frontend_base_url)
    from urllib.parse import quote
    redirect_url = f"{dest_origin}/sso-callback?code={quote(raw_code)}&next={quote(safe_next)}"

    return {
        'redirect_url': redirect_url,
        'target_portal': portal,
        'expires_in_seconds': SSO_TICKET_EXPIRY_SECONDS,
    }


@transaction.atomic
def exchange_cross_portal_sso_ticket(
    *,
    code: str,
    target_portal: str,
    request=None,
) -> dict:
    """
    Atomically redeem a 60-second SSO handoff ticket and issue fresh SimpleJWT credentials.

    Uses select_for_update() row locking to prevent parallel replay attacks, verifies audience
    target_portal parity, and embeds custom tenancy claims cleanly.

    :param code: Single-use URL-safe code from sso-callback URL.
    :param target_portal: Claimed target portal invoking exchange.
    :param request: Optional DRF request for audit metadata.
    :return: Dictionary containing access, refresh, next_path, and normalized user summary.
    :raises ValidationError: When code is missing, expired, already redeemed, or mismatched portal.
    """
    from apps.accounts.models import CrossPortalSSOTicket, SSOPortalTarget
    from apps.accounts.api.v1.serializers import CustomTokenObtainPairSerializer
    from apps.common.api.v1.services import record_audit_log

    clean_code = (code or '').strip()
    portal = (target_portal or '').strip().lower()
    if len(clean_code) < 16 or portal not in {SSOPortalTarget.CREATOR, SSOPortalTarget.BUSINESS, SSOPortalTarget.MARKETPLACE}:
        raise ValidationError("Invalid SSO handoff parameters.")

    # Step 1: Lock ticket row atomically and enforce single-use audience checks
    token_hash = _hash_reset_token(clean_code)
    ticket = CrossPortalSSOTicket.objects.select_for_update().select_related('user').filter(
        token_hash=token_hash,
        is_deleted=False,
    ).first()

    if not ticket or not ticket.is_usable():
        raise ValidationError("This SSO login ticket has expired or was already used.")
    if ticket.target_portal != portal:
        raise ValidationError("SSO ticket audience mismatch.")

    user = ticket.user
    if not user.is_active or user.is_deleted:
        raise ValidationError("Account is inactive.")

    if portal == SSOPortalTarget.CREATOR and user.role != UserRole.CREATOR and not user.is_superuser:
        raise ValidationError("Access forbidden: Only creator accounts can access Creator Hub.")
    if portal == SSOPortalTarget.BUSINESS and user.role != UserRole.BUSINESS and not user.is_superuser:
        raise ValidationError("Access forbidden: Only business accounts can access Business Suite.")

    # Step 2: Consume ticket atomically and mint JWT pair with standard tenancy claims
    ticket.used_at = timezone.now()
    ticket.save(update_fields=['used_at', 'updated_at'])

    refresh = CustomTokenObtainPairSerializer.get_token(user)
    record_audit_log(
        admin=user,
        action='SSO_TICKET_EXCHANGED',
        entity='CrossPortalSSOTicket',
        entity_id=str(ticket.id),
        request=request,
        result='SUCCESS',
        reason=f"Exchanged SSO ticket into {portal}",
    )

    return {
        'access': str(refresh.access_token),
        'refresh': str(refresh),
        'next_path': ticket.next_path or '/',
        'user': get_authenticated_user_summary(user),
    }


def list_saved_creators_summary(user: User) -> list:
    """
    Return normalized Creator card summaries saved by the authenticated user.

    :param user: Authenticated User instance.
    :return: List of serialized creator profile dicts matching marketplace Creator interface.
    """
    from apps.accounts.models import SavedCreatorBookmark
    from apps.creators.api.v1.serializers import PublicCreatorListSerializer

    bookmarks = SavedCreatorBookmark.objects.select_related(
        'creator',
        'creator__user',
        'creator__primary_location',
        'creator__primary_location__parent',
    ).prefetch_related(
        'creator__categories',
        'creator__social_accounts',
        'creator__services',
    ).filter(
        user=user,
        is_deleted=False,
        creator__is_deleted=False,
    ).order_by('-created_at')[:100]

    creators_list = [b.creator for b in bookmarks]
    return PublicCreatorListSerializer(creators_list, many=True).data


@transaction.atomic
def toggle_saved_creator_bookmark(*, user: User, creator_slug: str = '', creator_id: str = '') -> dict:
    """
    Toggle creator bookmark persistence for an authenticated user and synchronize
    with BusinessShortlist ('Saved Creators') for Business accounts.

    :param user: Authenticated User instance.
    :param creator_slug: Creator handle or slug identifier.
    :param creator_id: CreatorProfile UUID string fallback.
    :return: Dictionary containing creator_id, creator_slug, and boolean is_saved state.
    :raises ValidationError: When target creator profile is not found.
    """
    import uuid
    from apps.accounts.models import SavedCreatorBookmark
    from apps.businesses.models import BusinessShortlist, ShortlistEntry
    from apps.creators.models import CreatorProfile, ProfileStatus

    qs = CreatorProfile.objects.filter(status=ProfileStatus.ACTIVE, is_deleted=False)
    creator = None
    if creator_id:
        try:
            uid = uuid.UUID(str(creator_id).strip())
            creator = qs.filter(id=uid).first()
        except ValueError:
            pass
    if not creator and creator_slug:
        clean_slug = str(creator_slug).strip().lstrip('@').lower()
        creator = qs.filter(handle__iexact=clean_slug).first()

    if not creator:
        raise ValidationError("Creator not found.")

    existing = SavedCreatorBookmark.objects.filter(user=user, creator=creator, is_deleted=False).first()
    if existing:
        existing.soft_delete()
        is_saved = False
    else:
        soft_deleted = SavedCreatorBookmark.objects.filter(user=user, creator=creator, is_deleted=True).first()
        if soft_deleted:
            soft_deleted.restore()
        else:
            SavedCreatorBookmark.objects.create(user=user, creator=creator)
        is_saved = True

    # Mirror seamlessly with Business Suite Shortlists when saver is a Business account
    if user.role == UserRole.BUSINESS and hasattr(user, 'business_profile'):
        bp = user.business_profile
        shortlist, _ = BusinessShortlist.objects.get_or_create(
            business=bp,
            name="Saved Creators",
            defaults={'description': "Quick-saved creators roster.", 'color': 'emerald'},
        )
        if is_saved:
            ShortlistEntry.objects.get_or_create(shortlist=shortlist, creator=creator)
        else:
            ShortlistEntry.objects.filter(shortlist=shortlist, creator=creator).delete()

    return {
        'creator_id': str(creator.id),
        'creator_slug': creator.handle,
        'is_saved': is_saved,
    }


MFA_CHALLENGE_TTL_SECONDS = 300
MFA_MAX_ATTEMPTS = 5


def issue_mfa_email_challenge(*, user: User, portal: str = '') -> str:
    """
    Generate a single-use 6-digit numeric Email OTP challenge for MFA-enabled accounts.

    Stores only the salted SHA-256 hash of the OTP in server cache and emails the code
    to the authenticated user's verified email address.

    :param user: Authenticated User entity with mfa_enabled=True.
    :param portal: Optional normalized portal identifier ('admin', 'creator', 'business').
    :return: Opaque mfa_token challenge identifier to redeem at /api/v1/auth/mfa/verify/.
    """
    import hashlib
    import hmac
    from django.conf import settings
    from django.core.cache import cache
    from django.core.mail import send_mail

    # Step 1: Generate cryptographically secure 6-digit OTP and opaque challenge key
    otp_code = f"{secrets.randbelow(1000000):06d}"
    challenge_token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(f"{challenge_token}:{otp_code}".encode('utf-8')).hexdigest()

    # Step 2: Persist hashed challenge state in cache with strict 5-minute TTL
    cache.set(
        f"mfa_challenge:{challenge_token}",
        {
            'user_id': str(user.id),
            'code_hash': digest,
            'portal': (portal or '').strip().lower(),
            'attempts': 0,
        },
        timeout=MFA_CHALLENGE_TTL_SECONDS,
    )

    # Step 3: Dispatch OTP via email backend
    try:
        send_mail(
            subject="Your Influencers.com Verification Code",
            message=(
                f"Your one-time verification code is: {otp_code}\n\n"
                "This code expires in 5 minutes. If you did not attempt to sign in, "
                "please change your password immediately."
            ),
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'support@influencers.com'),
            recipient_list=[user.email],
            fail_silently=False,
        )
    except Exception:
        # Log failure safely without leaking OTP code
        import logging
        logging.getLogger(__name__).exception("Failed sending MFA verification email for user %s", user.id)

    return challenge_token


def verify_mfa_email_challenge(*, mfa_token: str, code: str) -> Dict[str, Any]:
    """
    Verify a 6-digit MFA Email OTP challenge and burn the single-use cache entry.

    Enforces maximum verification attempts (5 tries) before invalidating the challenge.

    :param mfa_token: Challenge token returned by /api/v1/auth/token/ when mfa_required=True.
    :param code: 6-digit verification code submitted by the user.
    :return: Dictionary containing verified 'user' instance and 'portal' string.
    :raises ValidationError: If challenge is missing/expired, attempts exceeded, or code mismatches.
    """
    import hashlib
    import hmac
    from django.core.cache import cache

    cache_key = f"mfa_challenge:{(mfa_token or '').strip()}"
    payload = cache.get(cache_key)
    if not payload or not isinstance(payload, dict):
        raise ValidationError("Verification session expired or invalid. Please sign in again.")

    # Step 1: Lock out after excessive failed attempts
    attempts = int(payload.get('attempts', 0))
    if attempts >= MFA_MAX_ATTEMPTS:
        cache.delete(cache_key)
        raise ValidationError("Maximum verification attempts exceeded. Please sign in again.")

    # Step 2: Constant-time hash comparison
    clean_code = (code or '').strip()
    submitted_digest = hashlib.sha256(f"{(mfa_token or '').strip()}:{clean_code}".encode('utf-8')).hexdigest()
    expected_digest = str(payload.get('code_hash', ''))
    if not clean_code or not hmac.compare_digest(submitted_digest, expected_digest):
        payload['attempts'] = attempts + 1
        cache.set(cache_key, payload, timeout=MFA_CHALLENGE_TTL_SECONDS)
        raise ValidationError("Invalid verification code.")

    # Step 3: Resolve active non-deleted user and burn single-use challenge
    user = User.objects.filter(id=payload.get('user_id'), is_active=True, is_deleted=False).first()
    if not user:
        cache.delete(cache_key)
        raise ValidationError("Account is inactive or unavailable.")

    cache.delete(cache_key)
    return {'user': user, 'portal': payload.get('portal', '')}

