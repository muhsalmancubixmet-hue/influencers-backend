from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from apps.accounts.models import (
    User,
    StaffProfile,
    RoleTemplate,
    RolePermission,
    StaffInvitation,
    UserRole
)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """
    Enhanced JWT token serializer embedding tenancy role, staff privileges,
    and polymorphic profile ID within access token claims and login response.
    """

    @classmethod
    def get_token(cls, user: User):
        """
        Populate custom token claims for immediate client-side tenant routing.
        
        :param user: Authenticated User entity.
        :return: Token payload with role, is_staff, and profile_id claims.
        """
        token = super().get_token(user)

        # Custom claims
        token['email'] = user.email
        token['role'] = user.role
        token['is_staff'] = (
            user.role in [UserRole.STAFF, UserRole.SUPER_ADMIN]
            or user.is_staff
            or user.is_superuser
        )

        # Polymorphic profile identifier lookup
        profile_id = None
        if user.role == UserRole.CREATOR and hasattr(user, 'creator_profile'):
            profile_id = str(user.creator_profile.id)
        elif user.role == UserRole.BUSINESS and hasattr(user, 'business_profile'):
            profile_id = str(user.business_profile.id)
        elif hasattr(user, 'staff_profile'):
            profile_id = str(user.staff_profile.id)

        token['profile_id'] = profile_id
        return token

    def validate(self, attrs):
        """
        Validate credentials, enforce tenant boundary access rules, and return token pair.
        
        Evaluates whether the authenticating user is authorized to access the requested portal
        (e.g., admin control panel vs creator workspace). Rejects cross-tenant logins immediately.
        
        :param attrs: Authentication payload (username/email and password).
        :return: Dictionary containing access token, refresh token, and user payload.
        :raises serializers.ValidationError: When credentials are invalid or user violates portal tenant boundary.
        """
        data = super().validate(attrs)

        # -------------------------------------------------------------
        # STEP 1: Determine target portal from request headers or body
        # -------------------------------------------------------------
        request = self.context.get('request')
        target_portal = None
        if request is not None:
            target_portal = (
                request.headers.get('X-Target-Portal')
                or request.META.get('HTTP_X_TARGET_PORTAL')
            )
        if not target_portal and hasattr(self, 'initial_data') and isinstance(self.initial_data, dict):
            target_portal = self.initial_data.get('portal')

        # -------------------------------------------------------------
        # STEP 2: Strict Tenant Boundary Enforcement (Rule 3)
        # -------------------------------------------------------------
        is_staff_user = (
            self.user.role in [UserRole.STAFF, UserRole.SUPER_ADMIN]
            or self.user.is_staff
            or self.user.is_superuser
        )

        normalized_portal = str(target_portal).strip().lower() if target_portal else ''
        if normalized_portal:
            if normalized_portal == 'admin' and not is_staff_user:
                raise serializers.ValidationError({
                    "detail": "Access forbidden: This administration control panel is strictly restricted to internal staff and super administrators. Influencer and creator accounts must sign in via the Creator Hub."
                })
            elif normalized_portal == 'creator' and self.user.role != UserRole.CREATOR and not self.user.is_superuser:
                if self.user.role == UserRole.BUSINESS:
                    raise serializers.ValidationError({
                        "detail": "Access forbidden: This portal is strictly restricted to creator accounts. Your email is registered as a Business account — please sign in via the Business Suite.",
                        "code": "wrong_portal",
                        "account_portal": "business",
                    })
                raise serializers.ValidationError({
                    "detail": "Access forbidden: This portal is strictly restricted to creator accounts."
                })
            elif normalized_portal == 'business' and self.user.role != UserRole.BUSINESS and not self.user.is_superuser:
                if self.user.role == UserRole.CREATOR:
                    raise serializers.ValidationError({
                        "detail": "Access forbidden: This portal is strictly restricted to business accounts. Your email is registered as a Creator account — please sign in via the Creator Hub.",
                        "code": "wrong_portal",
                        "account_portal": "creator",
                    })
                raise serializers.ValidationError({
                    "detail": "Access forbidden: This portal is strictly restricted to business accounts."
                })

        # -------------------------------------------------------------
        # STEP 3: Polymorphic profile identifier resolution
        # -------------------------------------------------------------
        profile_id = None
        if self.user.role == UserRole.CREATOR and hasattr(self.user, 'creator_profile'):
            profile_id = str(self.user.creator_profile.id)
        elif self.user.role == UserRole.BUSINESS and hasattr(self.user, 'business_profile'):
            profile_id = str(self.user.business_profile.id)
        elif hasattr(self.user, 'staff_profile'):
            profile_id = str(self.user.staff_profile.id)

        user_payload = {
            'id': str(self.user.id),
            'email': self.user.email,
            'first_name': self.user.first_name,
            'last_name': self.user.last_name,
            'role': self.user.role,
            'is_staff': is_staff_user,
            'profile_id': profile_id,
            'mfa_enabled': bool(self.user.mfa_enabled),
        }

        # -------------------------------------------------------------
        # STEP 4: Enforce Server-Side MFA Challenge when enabled
        # -------------------------------------------------------------
        if self.user.mfa_enabled:
            # Blacklist unused refresh token generated by parent serializer
            raw_refresh = data.get('refresh')
            if raw_refresh:
                try:
                    from rest_framework_simplejwt.tokens import RefreshToken
                    RefreshToken(raw_refresh).blacklist()
                except Exception:
                    pass
            from apps.accounts.api.v1.services import issue_mfa_email_challenge
            mfa_token = issue_mfa_email_challenge(user=self.user, portal=normalized_portal)
            return {
                'mfa_required': True,
                'mfa_token': mfa_token,
                'detail': 'Verification code sent to your registered email address.',
                'user': user_payload,
            }

        data['user'] = user_payload
        return data


class MfaVerifySerializer(serializers.Serializer):
    """
    Input contract for second-step MFA Email OTP challenge verification.
    """
    mfa_token = serializers.CharField(
        required=True,
        help_text="Opaque challenge token issued by /api/v1/auth/token/."
    )
    code = serializers.CharField(
        required=True,
        min_length=6,
        max_length=12,
        help_text="6-digit numeric verification code sent to account email."
    )


class RolePermissionSerializer(serializers.ModelSerializer):
    """Serializer representing granular module clearance tier in role template."""

    class Meta:
        model = RolePermission
        fields = ['id', 'module', 'access_level', 'weight']
        read_only_fields = ['id', 'weight']


class RoleTemplateSerializer(serializers.ModelSerializer):
    """
    Serializer representing a standard staff role template with clearance matrix.
    Computes url-safe slugs and maps system protection flags.
    """
    permissions = RolePermissionSerializer(many=True, read_only=True)
    assigned_count = serializers.IntegerField(source='assigned_staff.count', read_only=True)
    slug = serializers.SerializerMethodField(read_only=True)
    is_system = serializers.BooleanField(source='is_system_role', read_only=True)

    class Meta:
        model = RoleTemplate
        fields = [
            'id',
            'name',
            'slug',
            'description',
            'is_system',
            'assigned_count',
            'permissions',
            'created_at'
        ]
        read_only_fields = ['id', 'is_system', 'assigned_count', 'permissions', 'created_at']

    def get_slug(self, obj: RoleTemplate) -> str:
        """
        Derive URL-safe slug from role template name.

        :param obj: RoleTemplate instance.
        :return: Slugified lowercase role name string.
        """
        from django.utils.text import slugify
        return slugify(obj.name)


class StaffUserSerializer(serializers.ModelSerializer):
    """Compact serializer for user account fields bound to staff profiles."""

    class Meta:
        model = User
        fields = ['id', 'email', 'first_name', 'last_name', 'phone', 'is_active', 'last_login']
        read_only_fields = ['id', 'last_login']


class StaffProfileSerializer(serializers.ModelSerializer):
    """Comprehensive serializer for staff profiles with role template details."""
    user = StaffUserSerializer(read_only=True)
    role_template = RoleTemplateSerializer(read_only=True)
    role_template_id = serializers.UUIDField(write_only=True, required=False)

    class Meta:
        model = StaffProfile
        fields = [
            'id',
            'user',
            'role_template',
            'role_template_id',
            'is_active',
            'last_active_at',
            'created_at'
        ]
        read_only_fields = ['id', 'user', 'role_template', 'last_active_at', 'created_at']


class StaffInviteSerializer(serializers.Serializer):
    """Payload contract for dispatching staff onboarding invitations."""
    email = serializers.EmailField()
    role_template_id = serializers.CharField(max_length=100)
    first_name = serializers.CharField(max_length=50, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=50, required=False, allow_blank=True)

    def validate_role_template_id(self, value: str) -> str:
        """Resolve role template by UUID or case-insensitive name."""
        from apps.accounts.models import RoleTemplate
        import uuid

        clean_val = str(value).strip()
        role = None
        try:
            val_uuid = uuid.UUID(clean_val)
            role = RoleTemplate.objects.filter(id=val_uuid, is_deleted=False).first()
        except ValueError:
            pass

        if not role:
            role = RoleTemplate.objects.filter(name__iexact=clean_val, is_deleted=False).first()

        if not role:
            raise serializers.ValidationError(f"Role template '{value}' does not exist.")

        return str(role.id)


class StaffInvitationSerializer(serializers.ModelSerializer):
    """Serializer representing pending staff invitations."""
    role_name = serializers.CharField(source='role_template.name', read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    class Meta:
        model = StaffInvitation
        fields = [
            'id',
            'email',
            'role_template',
            'role_name',
            'token',
            'expires_at',
            'is_accepted',
            'is_expired',
            'created_at'
        ]
        read_only_fields = ['id', 'token', 'is_accepted', 'is_expired', 'created_at']


class StaffInviteAcceptSerializer(serializers.Serializer):
    """
    Payload contract for redeeming an administrative staff invitation.
    Validates token and minimum password constraints.
    """
    token = serializers.UUIDField(help_text="Invitation token received via email.")
    password = serializers.CharField(min_length=8, write_only=True, help_text="Desired account password.")
    first_name = serializers.CharField(max_length=50, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=50, required=False, allow_blank=True)

    def validate_password(self, value: str) -> str:
        """Enforce Django password validators on staff invite acceptance (REQ-SEC-05)."""
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            validate_password(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))
        return value


class StaffInviteRevokeSerializer(serializers.Serializer):
    """Payload contract for revoking or declining an administrative staff invitation."""
    token = serializers.UUIDField(help_text="Unguessable invitation UUID token.")


class CreatorRegistrationSerializer(serializers.Serializer):
    """
    Input serializer for creator public registration.
    Only requires email and username (handle) for onboarding.
    Password and display name are automatically initialized if not provided.
    """
    email = serializers.EmailField(
        required=True,
        help_text="Primary electronic mail address for account and sign-in."
    )
    username = serializers.CharField(
        required=False,
        max_length=80,
        help_text="Unique creator username / handle (e.g. 'mayasharma')."
    )
    handle = serializers.CharField(
        required=False,
        max_length=80,
        help_text="Alternate field alias for username."
    )
    password = serializers.CharField(
        required=False,
        write_only=True,
        min_length=8,
        allow_blank=True,
        help_text="Optional custom password. If omitted, a secure password is generated automatically."
    )
    display_name = serializers.CharField(
        required=False,
        max_length=150,
        allow_blank=True,
        help_text="Optional custom display name. If omitted, initialized from username."
    )

    def validate(self, attrs: dict) -> dict:
        """Ensure either username or handle is provided and URL-safe."""
        raw_username = attrs.get('username') or attrs.get('handle')
        if not raw_username:
            raise serializers.ValidationError({"username": "Username is required."})

        clean = raw_username.strip().lstrip('@').lower()
        if not clean:
            raise serializers.ValidationError({"username": "Username cannot be empty."})
        if any(c in clean for c in " /\\?#%&"):
            raise serializers.ValidationError({"username": "Username must be URL-safe without spaces or special characters."})

        attrs['username'] = clean
        attrs['handle'] = clean
        return attrs

    def validate_password(self, value: str) -> str:
        """
        Enforce Django password strength validators when a custom password is provided.

        :param value: Submitted password string.
        :return: Validated password string.
        :raises serializers.ValidationError: If password fails complexity/common checks.
        """
        if value:
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                validate_password(value)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(list(exc.messages))
        return value


class EmailVerificationSerializer(serializers.Serializer):
    """
    Input serializer for email token verification.
    """
    token = serializers.CharField(
        required=True,
        help_text="Verification token received via magic link email."
    )
    email = serializers.EmailField(
        required=False,
        allow_blank=True,
        help_text="Optional creator email for fallback token matching."
    )


class RevokeRegistrationSerializer(serializers.Serializer):
    """
    Input serializer for instantaneous account registration revocation.
    """
    token = serializers.CharField(
        required=True,
        help_text="Revocation token received via email revocation button."
    )


class PasswordChangeSerializer(serializers.Serializer):
    """
    Payload contract for authenticated credential changes.
    Validates current password before setting new password.
    """
    current_password = serializers.CharField(
        required=True,
        write_only=True,
        style={'input_type': 'password'},
        help_text="Current login password for identity verification."
    )
    new_password = serializers.CharField(
        required=True,
        write_only=True,
        min_length=8,
        style={'input_type': 'password'},
        help_text="New strong password (min 8 characters)."
    )

    def validate_current_password(self, value: str) -> str:
        """
        Verify current password against authenticated user.
        
        :param value: Submitted current password string.
        :return: Validated current password string.
        :raises serializers.ValidationError: If current password does not match.
        """
        request = self.context.get('request')
        if not request or not request.user or not request.user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value: str) -> str:
        """
        Enforce Django password complexity validators on new password updates.

        :param value: Submitted replacement password string.
        :return: Validated password string.
        :raises serializers.ValidationError: If password violates security rules.
        """
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError
        request = self.context.get('request')
        user = request.user if request and request.user.is_authenticated else None
        try:
            validate_password(value, user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))
        return value

    def validate(self, attrs: dict) -> dict:
        """
        Ensure new password differs from current password.
        
        :param attrs: Validated serializer fields.
        :return: Sanitized attributes dictionary.
        :raises serializers.ValidationError: If new password matches current password.
        """
        if attrs.get('current_password') == attrs.get('new_password'):
            raise serializers.ValidationError({"new_password": "New password cannot be identical to current password."})
        return attrs


class AccountDeleteSerializer(serializers.Serializer):
    """
    Payload contract for confirming account deletion in danger zone.
    Requires password verification to prevent accidental purge.
    """
    password = serializers.CharField(
        required=True,
        write_only=True,
        style={'input_type': 'password'},
        help_text="User password required to authorize permanent account deletion."
    )

    def validate_password(self, value: str) -> str:
        """
        Verify password before authorizing deletion.
        
        :param value: Submitted confirmation password.
        :return: Validated password.
        :raises serializers.ValidationError: If password verification fails.
        """
        request = self.context.get('request')
        if not request or not request.user or not request.user.check_password(value):
            raise serializers.ValidationError("Password verification failed. Incorrect password.")
        return value


class PasswordResetRequestSerializer(serializers.Serializer):
    """Payload contract for requesting a single-use password reset email link."""

    email = serializers.EmailField(
        required=True,
        help_text="Registered email address associated with the Creator, Business, or Staff account."
    )


class PasswordResetTokenVerifySerializer(serializers.Serializer):
    """Payload contract for validating a password reset link before rendering reset inputs."""

    token = serializers.CharField(
        required=True,
        min_length=16,
        help_text="Single-use URL-safe password reset token."
    )


class PasswordResetConfirmSerializer(serializers.Serializer):
    """Payload contract for redeeming a reset token and setting a validated new password."""

    token = serializers.CharField(
        required=True,
        min_length=16,
        help_text="Single-use URL-safe token received via password reset email."
    )
    new_password = serializers.CharField(
        required=True,
        write_only=True,
        min_length=8,
        style={'input_type': 'password'},
        help_text="New strong account password (minimum 8 characters)."
    )
    confirm_password = serializers.CharField(
        required=False,
        write_only=True,
        allow_blank=True,
        style={'input_type': 'password'},
        help_text="Optional matching password confirmation field."
    )

    def validate(self, attrs: dict) -> dict:
        """
        Ensure new_password matches confirm_password when confirm_password is supplied.

        :param attrs: Submitted serializer fields.
        :return: Validated fields dictionary.
        :raises serializers.ValidationError: If password confirmation does not match.
        """
        confirm = attrs.get('confirm_password')
        if confirm and attrs.get('new_password') != confirm:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return attrs


class SSOTicketRequestSerializer(serializers.Serializer):
    """Input contract for requesting a single-use encrypted cross-portal SSO handoff link."""

    target_portal = serializers.ChoiceField(
        choices=['creator', 'business', 'marketplace'],
        help_text="Destination portal key ('creator', 'business', or 'marketplace')."
    )
    next_path = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        default='/',
        help_text="Safe relative route path inside destination portal starting with '/'."
    )

    def validate_next_path(self, value: str) -> str:
        """
        Enforce strict relative URL path formatting preventing open-redirect vulnerabilities.

        :param value: Candidate redirect path string.
        :return: Sanitized relative path starting with single '/'.
        """
        clean = (value or '/').strip()
        if not clean.startswith('/') or clean.startswith('//'):
            return '/'
        return clean


class SSOTicketExchangeSerializer(serializers.Serializer):
    """Input contract for redeeming a 60-second single-use SSO handoff ticket for JWT credentials."""

    code = serializers.CharField(
        required=True,
        min_length=16,
        help_text="Single-use URL-safe SSO handoff code."
    )
    target_portal = serializers.ChoiceField(
        choices=['creator', 'business', 'marketplace'],
        help_text="Portal identifier confirming token audience."
    )


class SavedCreatorToggleSerializer(serializers.Serializer):
    """Input contract for toggling an authenticated creator bookmark."""

    creator_slug = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=120,
        help_text="Creator handle or slug."
    )
    creator_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="CreatorProfile UUID."
    )

    def validate(self, attrs: dict) -> dict:
        """
        Require at least one creator identifier (creator_slug or creator_id).

        :param attrs: Candidate payload fields.
        :return: Validated attribute dict.
        :raises serializers.ValidationError: If neither creator_slug nor creator_id is supplied.
        """
        if not attrs.get('creator_slug') and not attrs.get('creator_id'):
            raise serializers.ValidationError("Either creator_slug or creator_id is required.")
        return attrs



